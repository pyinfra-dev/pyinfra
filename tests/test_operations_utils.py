from unittest import TestCase
from unittest.mock import MagicMock, patch

import pytest

from pyinfra.context import ctx_host
from pyinfra.facts.apt import AptPackageProvides, SimulateOperationWillChange
from pyinfra.facts.deb import DebPackages
from pyinfra.facts.server import Hostname, LinuxName
from pyinfra.facts.util.packages import PackageInfo, PackageStatus
from pyinfra.operations import apt
from pyinfra.operations.util import all_fact, any_fact
from pyinfra.operations.util.docker import parse_image_reference, parse_registry
from pyinfra.operations.util.files import (
    apply_symbolic_mode,
    ensure_mode_int,
    generate_color_diff,
    generate_diff,
    unix_path_join,
)
from pyinfra.operations.util.packaging import ensure_packages


@pytest.mark.parametrize("factory", [any_fact, all_fact])
def test_fact_conditions(factory):
    condition = factory(Hostname, LinuxName)
    for values in [(None, []), ([], "found"), ({"found": True}, 0), (1, ["found"])]:
        host = MagicMock()
        host.get_fact.side_effect = values
        host.get_fact.assert_not_called()
        expected = any(values) if factory is any_fact else all(values)
        with ctx_host.use(host):
            assert condition() is expected
        short_circuited = bool(values[0]) if factory is any_fact else not values[0]
        assert host.get_fact.call_count == (1 if short_circuited else 2)
        host.get_fact.assert_any_call(Hostname)
        host.get_fact.reset_mock(side_effect=True)
        host.get_fact.side_effect = values
        with ctx_host.use(host):
            assert condition() is expected
    assert factory()() is (factory is all_fact)
    with ctx_host.use(host):
        host.get_fact.side_effect = ValueError("fact failed")
        with pytest.raises(ValueError, match="fact failed"):
            condition()


class TestGenerateDiff(TestCase):
    def test_plain_diff_markers(self):
        lines = list(generate_diff(["a\n", "b\n", "c\n"], ["a\n", "X\n", "c\n", "d\n"]))
        text = "\n".join(lines)
        # Plain markers, no ANSI escapes.
        assert "\x1b" not in text
        assert any(line.startswith("@@ ") for line in lines)
        assert "- b" in lines
        assert "+ X" in lines
        assert "+ d" in lines
        assert "  a" in lines  # context line

    def test_empty_diff(self):
        assert list(generate_diff(["a\n"], ["a\n"])) == []


class TestGenerateColorDiff(TestCase):
    def test_color_diff_wraps_changes_with_format_text(self):
        # ``format_text`` is terminal-gated (plain when not a TTY), so assert the
        # colour wrapping is applied to -/+ lines rather than checking raw ANSI.
        with patch("pyinfra.operations.util.files.format_text") as fake_format:
            fake_format.side_effect = lambda text, fg: f"<{fg}>{text}"
            lines = list(generate_color_diff(["a\n", "b\n"], ["a\n", "X\n"]))
        assert "<red>- b" in lines
        assert "<green>+ X" in lines
        # Hunk header and context stay plain.
        assert "@@ -1,2 +1,2 @@" in lines
        assert "  a" in lines


class TestUnixPathJoin(TestCase):
    def test_simple_path(self):
        assert unix_path_join("home", "pyinfra") == "home/pyinfra"

    def test_absolute_path(self):
        assert unix_path_join("/", "home", "pyinfra") == "/home/pyinfra"

    def test_multiple_slash_path(self):
        assert unix_path_join("/", "home/", "pyinfra") == "/home/pyinfra"

    def test_end_slash_path(self):
        assert unix_path_join("/", "home", "pyinfra/") == "/home/pyinfra/"


class TestEnsureModeInt(TestCase):
    def test_int_passes_through(self):
        assert ensure_mode_int(644) == 644

    def test_plain_string(self):
        assert ensure_mode_int("644") == 644

    def test_zero_prefixed_string(self):
        assert ensure_mode_int("0644") == 644

    def test_octal_prefixed_string(self):
        assert ensure_mode_int("0o644") == 644

    def test_uppercase_octal_prefixed_string(self):
        assert ensure_mode_int("0O644") == 644

    def test_none_passes_through(self):
        assert ensure_mode_int(None) is None

    def test_symbolic_mode_passes_through(self):
        assert ensure_mode_int("u+x") == "u+x"

    def test_setuid_mode(self):
        assert ensure_mode_int("4755") == 4755

    def test_non_octal_int_raises(self):
        with pytest.raises(ValueError, match="non-octal digits"):
            ensure_mode_int(899)

    def test_non_octal_string_raises(self):
        with pytest.raises(ValueError, match="non-octal digits"):
            ensure_mode_int("0o899")


class TestApplySymbolicMode(TestCase):
    def test_add(self):
        assert apply_symbolic_mode(700, "g+rx,o+r") == 754

    def test_remove(self):
        assert apply_symbolic_mode(777, "o-rwx") == 770

    def test_set(self):
        assert apply_symbolic_mode(777, "u=rwx,g=rx,o=") == 750

    def test_all(self):
        assert apply_symbolic_mode(700, "a+r") == 744

    def test_several_actions_in_one_clause(self):
        assert apply_symbolic_mode(640, "u+x-w") == 540

    def test_no_change(self):
        assert apply_symbolic_mode(770, "u+rwx,g+rwx,o-rwx") == 770

    def test_repeated_letters(self):
        assert apply_symbolic_mode(0, "uu+r,ua+w") == 622

    def test_unknown_returns_none(self):
        # No u/g/o/a depends on the umask, and X/s/t aren't handled
        assert apply_symbolic_mode(755, "+x") is None
        assert apply_symbolic_mode(755, "u+X") is None
        assert apply_symbolic_mode(755, "g+s") is None
        assert apply_symbolic_mode(755, "u=g") is None
        assert apply_symbolic_mode(755, "") is None

    def test_special_bits_return_none(self):
        assert apply_symbolic_mode(2775, "g+w") is None


class TestParseRegistry(TestCase):
    def test_registry_with_port(self):
        """Test parsing registry with valid port number."""
        host, port = parse_registry("registry.io:5000")
        assert host == "registry.io"
        assert port == 5000

    def test_registry_without_port(self):
        """Test parsing registry without port."""
        host, port = parse_registry("registry.io")
        assert host == "registry.io"
        assert port is None

    def test_localhost_with_port(self):
        """Test parsing localhost with port."""
        host, port = parse_registry("localhost:8080")
        assert host == "localhost"
        assert port == 8080

    def test_ip_address_with_port(self):
        """Test parsing IP address with port."""
        host, port = parse_registry("192.168.1.100:5000")
        assert host == "192.168.1.100"
        assert port == 5000

    def test_invalid_port_raises_error(self):
        """Test that non-numeric port raises ValueError."""
        with pytest.raises(ValueError, match="Invalid port.*'abc' is not a valid port number"):
            parse_registry("registry.io:abc")

    def test_empty_port_raises_error(self):
        """Test that empty port raises ValueError."""
        with pytest.raises(ValueError, match="port cannot be empty"):
            parse_registry("registry.io:")

    def test_negative_port_raises_error(self):
        """Test that negative port raises ValueError."""
        with pytest.raises(ValueError, match="Invalid port number.*must be between 0 and 65535"):
            parse_registry("registry.io:-1")

    def test_port_too_large_raises_error(self):
        """Test that port > 65535 raises ValueError."""
        with pytest.raises(ValueError, match="Invalid port number.*must be between 0 and 65535"):
            parse_registry("registry.io:65536")

    def test_float_port_raises_error(self):
        """Test that float port raises ValueError."""
        with pytest.raises(ValueError, match="Invalid port.*'5000.5' is not a valid port number"):
            parse_registry("registry.io:5000.5")


class TestParseImageReference(TestCase):
    def test_simple_repository(self):
        """Test parsing simple repository name."""
        ref = parse_image_reference("nginx")
        assert ref.repository == "nginx"
        assert ref.tag == "latest"
        assert ref.namespace is None
        assert ref.registry_host is None
        assert ref.registry_port is None
        assert ref.digest is None

    def test_repository_with_tag(self):
        """Test parsing repository with tag."""
        ref = parse_image_reference("nginx:1.21")
        assert ref.repository == "nginx"
        assert ref.tag == "1.21"
        assert ref.namespace is None
        assert ref.registry_host is None
        assert ref.registry_port is None
        assert ref.digest is None

    def test_repository_with_digest(self):
        """Test parsing repository with digest."""
        ref = parse_image_reference("nginx@sha256:abc123")
        assert ref.repository == "nginx"
        assert ref.digest == "sha256:abc123"
        assert ref.namespace is None
        assert ref.registry_host is None
        assert ref.registry_port is None
        assert ref.tag is None

    def test_repository_with_tag_and_digest(self):
        """Test parsing repository with both tag and digest."""
        ref = parse_image_reference("nginx:1.21@sha256:abc123")
        assert ref.repository == "nginx"
        assert ref.tag == "1.21"
        assert ref.digest == "sha256:abc123"
        assert ref.namespace is None
        assert ref.registry_host is None
        assert ref.registry_port is None

    def test_namespace_repository(self):
        """Test parsing namespace/repository."""
        ref = parse_image_reference("library/nginx")
        assert ref.repository == "nginx"
        assert ref.namespace == "library"
        assert ref.tag == "latest"
        assert ref.registry_host is None
        assert ref.registry_port is None
        assert ref.digest is None

    def test_namespace_repository_with_tag(self):
        """Test parsing namespace/repository:tag."""
        ref = parse_image_reference("library/nginx:1.21")
        assert ref.repository == "nginx"
        assert ref.namespace == "library"
        assert ref.tag == "1.21"
        assert ref.registry_host is None
        assert ref.registry_port is None
        assert ref.digest is None

    def test_registry_repository(self):
        """Test parsing registry.io/repository."""
        ref = parse_image_reference("registry.io/nginx")
        assert ref.repository == "nginx"
        assert ref.registry_host == "registry.io"
        assert ref.tag == "latest"
        assert ref.namespace is None
        assert ref.registry_port is None
        assert ref.digest is None

    def test_registry_with_port_repository(self):
        """Test parsing registry.io:5000/repository."""
        ref = parse_image_reference("registry.io:5000/nginx")
        assert ref.repository == "nginx"
        assert ref.registry_host == "registry.io"
        assert ref.registry_port == 5000
        assert ref.tag == "latest"
        assert ref.namespace is None
        assert ref.digest is None

    def test_registry_namespace_repository(self):
        """Test parsing registry.io/namespace/repository."""
        ref = parse_image_reference("registry.io/library/nginx")
        assert ref.repository == "nginx"
        assert ref.namespace == "library"
        assert ref.registry_host == "registry.io"
        assert ref.tag == "latest"
        assert ref.registry_port is None
        assert ref.digest is None

    def test_registry_with_port_namespace_repository(self):
        """Test parsing registry.io:5000/namespace/repository:tag."""
        ref = parse_image_reference("registry.io:5000/library/nginx:1.21")
        assert ref.repository == "nginx"
        assert ref.namespace == "library"
        assert ref.registry_host == "registry.io"
        assert ref.registry_port == 5000
        assert ref.tag == "1.21"
        assert ref.digest is None

    def test_nested_namespace(self):
        """Test parsing with nested namespace."""
        ref = parse_image_reference("registry.io/org/team/app:v1.0")
        assert ref.repository == "app"
        assert ref.namespace == "org/team"
        assert ref.registry_host == "registry.io"
        assert ref.tag == "v1.0"
        assert ref.registry_port is None
        assert ref.digest is None

    def test_localhost_registry(self):
        """Test parsing localhost registry."""
        ref = parse_image_reference("localhost:5000/myapp")
        assert ref.repository == "myapp"
        assert ref.registry_host == "localhost"
        assert ref.registry_port == 5000
        assert ref.tag == "latest"
        assert ref.namespace is None
        assert ref.digest is None

    def test_ip_address_registry(self):
        """Test parsing IP address registry."""
        ref = parse_image_reference("192.168.1.100:5000/myapp:latest")
        assert ref.repository == "myapp"
        assert ref.registry_host == "192.168.1.100"
        assert ref.registry_port == 5000
        assert ref.tag == "latest"
        assert ref.namespace is None
        assert ref.digest is None

    def test_complex_tag_with_colon_in_registry(self):
        """Test that colon in registry doesn't interfere with tag parsing."""
        ref = parse_image_reference("registry.io:5000/nginx:alpine-3.14")
        assert ref.repository == "nginx"
        assert ref.registry_host == "registry.io"
        assert ref.registry_port == 5000
        assert ref.tag == "alpine-3.14"
        assert ref.namespace is None
        assert ref.digest is None

    def test_property_name(self):
        """Test the name property."""
        ref = parse_image_reference("registry.io:5000/library/nginx:1.21")
        assert ref.repository == "nginx"
        assert ref.namespace == "library"
        assert ref.registry_host == "registry.io"
        assert ref.registry_port == 5000
        assert ref.tag == "1.21"
        assert ref.name == "registry.io:5000/library/nginx"
        assert ref.digest is None

    def test_property_registry(self):
        """Test the registry property."""
        ref = parse_image_reference("registry.io:5000/nginx")
        assert ref.repository == "nginx"
        assert ref.registry_host == "registry.io"
        assert ref.registry_port == 5000
        assert ref.tag == "latest"
        assert ref.registry == "registry.io:5000"
        assert ref.namespace is None
        assert ref.digest is None

    def test_property_registry_without_port(self):
        """Test the registry property without port."""
        ref = parse_image_reference("registry.io/nginx")
        assert ref.repository == "nginx"
        assert ref.registry_host == "registry.io"
        assert ref.tag == "latest"
        assert ref.registry == "registry.io"
        assert ref.namespace is None
        assert ref.registry_port is None
        assert ref.digest is None

    def test_property_full_reference(self):
        """Test the full_reference property."""
        ref = parse_image_reference("registry.io:5000/library/nginx:1.21@sha256:abc123")
        assert ref.repository == "nginx"
        assert ref.namespace == "library"
        assert ref.registry_host == "registry.io"
        assert ref.registry_port == 5000
        assert ref.tag == "1.21"
        assert ref.digest == "sha256:abc123"
        assert ref.full_reference == "registry.io:5000/library/nginx:1.21@sha256:abc123"

    def test_empty_image_raises_error(self):
        """Test that empty image raises ValueError."""
        with pytest.raises(ValueError, match="Image reference cannot be empty"):
            parse_image_reference("")

    def test_whitespace_only_image_raises_error(self):
        """Test that whitespace-only image raises ValueError."""
        with pytest.raises(ValueError, match="Image reference cannot be empty"):
            parse_image_reference("   ")

    def test_none_image_raises_error(self):
        """Test that None image raises ValueError."""
        with pytest.raises(ValueError, match="Image reference cannot be empty"):
            parse_image_reference(None)

    def test_invalid_registry_port_raises_error(self):
        """Test that invalid registry port raises ValueError."""
        with pytest.raises(ValueError, match="Invalid port.*'abc' is not a valid port number"):
            parse_image_reference("registry.io:abc/nginx")

    def test_whitespace_trimmed(self):
        """Test that whitespace is trimmed from input."""
        ref = parse_image_reference("  nginx:latest  ")
        assert ref.repository == "nginx"
        assert ref.tag == "latest"
        assert ref.namespace is None
        assert ref.registry_host is None
        assert ref.registry_port is None
        assert ref.digest is None

    def test_github_container_registry_image(self):
        """Test parsing GitHub Container Registry image."""
        ref = parse_image_reference("ghcr.io/owner/myapp:v1.2.3")
        assert ref.repository == "myapp"
        assert ref.namespace == "owner"
        assert ref.registry_host == "ghcr.io"
        assert ref.tag == "v1.2.3"
        assert ref.registry_port is None
        assert ref.digest is None


class TestEnsurePackagesDualFormat(TestCase):
    """ensure_packages must accept both dict[str, set[str]] and dict[str, PackageInfo]."""

    def _run(self, current_packages, packages=("vim",), latest=False, present=True):
        host = MagicMock()
        return list(
            ensure_packages(
                host,
                list(packages),
                current_packages,
                present=present,
                install_command="install",
                uninstall_command="uninstall",
                latest=latest,
                upgrade_command="upgrade",
            )
        ), host

    def test_old_format_installed_no_latest(self):
        commands, host = self._run({"vim": {"9.0"}}, latest=False)
        assert commands == []
        host.noop.assert_called_once_with("package vim is installed (9.0)")

    def test_old_format_multiple_versions_noop_is_sorted(self):
        # Sets are hash-randomized; the noop string must be deterministic.
        commands, host = self._run({"vim": {"9.0-1", "9.0"}}, latest=False)
        assert commands == []
        host.noop.assert_called_once_with("package vim is installed (9.0,9.0-1)")

    def test_old_format_latest_blindly_upgrades(self):
        commands, _ = self._run({"vim": {"9.0"}}, latest=True)
        assert commands == ["upgrade vim"]

    def test_old_format_missing_installs(self):
        commands, _ = self._run({}, latest=False)
        assert commands == ["install vim"]

    def test_new_format_installed_uses_status(self):
        current = {
            "vim": PackageInfo(
                name="vim", installed_versions=("9.0",), status=PackageStatus.INSTALLED
            )
        }
        commands, host = self._run(current, latest=False)
        assert commands == []
        host.noop.assert_called_once_with("package vim is installed (9.0)")

    def test_new_format_latest_only_upgrades_upgradeable(self):
        current = {
            "vim": PackageInfo(
                name="vim",
                installed_versions=("9.0",),
                available_version="9.1",
                status=PackageStatus.UPGRADEABLE,
            ),
            "git": PackageInfo(
                name="git", installed_versions=("2.40",), status=PackageStatus.INSTALLED
            ),
        }
        commands, host = self._run(current, packages=("vim", "git"), latest=True)
        assert commands == ["upgrade vim"]
        host.noop.assert_any_call("package git is up to date (2.40)")

    def test_new_format_latest_uses_status_over_generic_version_order(self):
        current = {
            "vim": PackageInfo(
                name="vim",
                installed_versions=("2.0",),
                available_version="1:2.0",
                status=PackageStatus.UPGRADEABLE,
            )
        }
        commands, _ = self._run(current, latest=True)
        assert commands == ["upgrade vim"]

    def test_new_format_held_is_noop_even_when_latest(self):
        current = {
            "vim": PackageInfo(
                name="vim",
                installed_versions=("9.0",),
                available_version="9.1",
                status=PackageStatus.HELD,
            )
        }
        commands, host = self._run(current, latest=True)
        assert commands == []
        host.noop.assert_called_once_with("package vim is held")

    def test_new_format_missing_installs(self):
        commands, _ = self._run({}, latest=False)
        assert commands == ["install vim"]

    def test_new_format_versioned_match_is_noop(self):
        current = {
            "vim": PackageInfo(
                name="vim", installed_versions=("9.0",), status=PackageStatus.INSTALLED
            )
        }
        host = MagicMock()
        commands = list(
            ensure_packages(
                host,
                ["vim=9.0"],
                current,
                present=True,
                install_command="install",
                uninstall_command="uninstall",
                latest=False,
                upgrade_command="upgrade",
                version_join="=",
            )
        )
        assert commands == []
        host.noop.assert_called_once_with("package vim is installed (9.0)")

    def test_new_format_versioned_mismatch_installs_pinned(self):
        current = {
            "vim": PackageInfo(
                name="vim", installed_versions=("9.0",), status=PackageStatus.INSTALLED
            )
        }
        host = MagicMock()
        commands = list(
            ensure_packages(
                host,
                ["vim=9.1"],
                current,
                present=True,
                install_command="install",
                uninstall_command="uninstall",
                latest=False,
                upgrade_command="upgrade",
                version_join="=",
            )
        )
        assert commands == ["install vim=9.1"]

    def test_new_format_upgradeable_with_pinned_version_installs_not_upgrades(self):
        current = {
            "vim": PackageInfo(
                name="vim",
                installed_versions=("9.0",),
                available_version="9.1",
                status=PackageStatus.UPGRADEABLE,
            )
        }
        host = MagicMock()
        commands = list(
            ensure_packages(
                host,
                ["vim=9.1"],
                current,
                present=True,
                install_command="install",
                uninstall_command="uninstall",
                latest=True,
                upgrade_command="upgrade",
                version_join="=",
            )
        )
        # Pinned-version request: install path, never upgrade path.
        assert commands == ["install vim=9.1"]

    def test_new_format_uninstall_removes_installed_package(self):
        current = {
            "vim": PackageInfo(
                name="vim", installed_versions=("9.0",), status=PackageStatus.INSTALLED
            )
        }
        commands, _ = self._run(current, present=False)
        assert commands == ["uninstall vim"]

    def test_new_format_uninstall_held_package_proceeds(self):
        # HELD blocks auto-upgrade, not explicit removal: uninstall must still proceed.
        current = {
            "vim": PackageInfo(name="vim", installed_versions=("9.0",), status=PackageStatus.HELD)
        }
        commands, _ = self._run(current, present=False)
        assert commands == ["uninstall vim"]

    def test_new_format_uninstall_missing_package_is_noop(self):
        commands, host = self._run({}, present=False)
        assert commands == []
        host.noop.assert_called_once_with("package vim is not installed")

    def test_new_format_multi_version_noop_lists_all_versions(self):
        # rpm-family installonly packages can have multiple installed versions.
        current = {
            "kernel": PackageInfo(
                name="kernel",
                installed_versions=("5.10.0-26", "6.1.0-13"),
                status=PackageStatus.INSTALLED,
            )
        }
        commands, host = self._run(current, packages=("kernel",), latest=False)
        assert commands == []
        host.noop.assert_called_once_with("package kernel is installed (5.10.0-26,6.1.0-13)")

    def test_new_format_multi_version_pinned_match_against_any_version(self):
        # Pinning to a non-highest installed version still counts as installed.
        current = {
            "kernel": PackageInfo(
                name="kernel",
                installed_versions=("5.10.0-26", "6.1.0-13"),
                status=PackageStatus.INSTALLED,
            )
        }
        host = MagicMock()
        commands = list(
            ensure_packages(
                host,
                ["kernel=5.10.0-26"],
                current,
                present=True,
                install_command="install",
                uninstall_command="uninstall",
                latest=False,
                upgrade_command="upgrade",
                version_join="=",
            )
        )
        assert commands == []
        host.noop.assert_called_once_with("package kernel is installed (5.10.0-26,6.1.0-13)")


class TestAptPackagesOrdering(TestCase):
    """
    Commands are executed as the operation yields them, so ``apt.packages`` must read the
    facts again after ``update`` and ``upgrade`` have run, or it misses what they changed.
    Static fixtures can't change a fact part way through, hence these tests.
    """

    def _make_host(self, installed, provides):
        def get_fact(fact_cls, *args, **kwargs):
            if fact_cls is DebPackages:
                return installed
            if fact_cls is AptPackageProvides:
                return provides
            if fact_cls is SimulateOperationWillChange:
                return {}
            raise AssertionError(f"unexpected fact: {fact_cls}")

        host = MagicMock()
        host.get_fact.side_effect = get_fact
        return host

    def test_installed_packages_are_read_after_upgrade(self):
        installed = {"foo": ["1.0"]}

        with ctx_host.use(self._make_host(installed, [])):
            commands = apt.packages._inner(packages=["foo=1.0"], update=True, upgrade=True)

            assert next(commands) == "apt-get update"
            assert "upgrade" in str(next(commands))

            # The upgrade moves foo past the requested version
            installed["foo"] = ["2.0"]

            remaining = [str(command) for command in commands]

        assert len(remaining) == 1
        assert remaining[0].endswith("install foo=1.0")

    def test_package_providers_are_read_after_update(self):
        provides: list[list[str]] = []

        with ctx_host.use(self._make_host({"foo-impl": ["1.0"]}, provides)):
            commands = apt.packages._inner(packages=["foo"], update=True)

            assert next(commands) == "apt-get update"

            # The updated lists show that an installed package already provides foo
            provides.append(["foo-impl", "1.0"])

            assert list(commands) == []
